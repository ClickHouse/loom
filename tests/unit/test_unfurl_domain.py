"""The pure rules of unfurled links: the stored option and what a write applies of it,
which links are read and which look like capability URLs, the quoted block, and the
sections' ranges as stored, carried, remapped and served."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from server.core.hashing import sha256_text
from server.knowledge.domain import hidden_text
from server.knowledge.domain.unfurl import (
    LINKS_SCANNED_MAX,
    Sections,
    StoredUnfurl,
    UnfurlMark,
    append,
    capability_reason,
    carried,
    clean_text,
    complement,
    effective,
    host_of,
    limit_in_force,
    links_in,
    marks_for,
    quote_block,
    ranges_of,
    rewritten,
    served_json,
    served_ranges,
    stored_of,
)

AT = datetime(2026, 1, 14, 9, 30, tzinfo=UTC)
LIMITS = {"per_item_max": 3, "timeout_max": 10, "max_chars_max": 10_000}


def test_a_stored_option_reads_back_and_a_value_this_build_does_not_read_is_none() -> None:
    st = StoredUnfurl(hosts=("docs.example.com",), per_item=2, key_patterns=("/s/[a-z]+",))
    assert stored_of(st.json()) == st
    assert stored_of("") is None
    assert stored_of("{") is None
    assert stored_of(json.dumps({"v": 2, "hosts": ["docs.example.com"]})) is None
    assert stored_of(json.dumps({"v": 1, "hosts": "docs.example.com"})) is None
    assert stored_of(json.dumps({"v": 1, "hosts": [], "per_item": "2"})) is None


def test_each_limit_is_the_lower_of_the_sources_and_the_settings() -> None:
    assert limit_in_force(None, 3) == 3
    assert limit_in_force(5, 3) == 3
    assert limit_in_force(1, 3) == 1
    cfg = effective(StoredUnfurl(hosts=("a.example.com",), per_item=9, timeout_s=2), **LIMITS)
    assert cfg is not None
    assert (cfg.per_item, cfg.timeout_s, cfg.max_chars) == (3, 2, 10_000)
    assert cfg.hosts == frozenset({"a.example.com"})


def test_no_option_no_host_or_a_per_item_limit_of_zero_unfurls_nothing() -> None:
    assert effective(None, **LIMITS) is None
    assert effective(StoredUnfurl(hosts=()), **LIMITS) is None
    assert effective(StoredUnfurl(hosts=("a.example.com",), per_item=0), **LIMITS) is None
    lowered = {**LIMITS, "per_item_max": 0}
    assert effective(StoredUnfurl(hosts=("a.example.com",)), **lowered) is None


def test_links_are_read_once_in_order_without_trailing_punctuation() -> None:
    text = (
        "See https://a.example.com/x, then (https://b.example.com/y). "
        "Again https://a.example.com/x and http://c.example.com/z!"
    )
    assert links_in(text) == [
        "https://a.example.com/x",
        "https://b.example.com/y",
        "http://c.example.com/z",
    ]


def test_a_link_inside_a_hidden_passage_is_never_read() -> None:
    text = "open https://a.example.com/1 hidden https://b.example.com/2 end"
    start = text.index("hidden")
    assert links_in(text, [(start, start + 40)]) == ["https://a.example.com/1"]


def test_a_link_inside_nested_hidden_passages_is_never_read() -> None:
    """Fails when a link inside an outer passage but past an inner one it holds is read:
    an extraction's passage and the screen's comment inside it are both skipped."""
    text = "open https://a.example.com/1 hidden <!-- x --> https://b.example.com/2 end"
    outer = (text.index("hidden"), text.index(" end"))
    inner = (text.index("<!--"), text.index("-->") + 3)
    assert links_in(text, [outer, inner]) == ["https://a.example.com/1"]


def test_at_most_the_scanned_bound_of_links_is_read() -> None:
    text = " ".join(f"https://a.example.com/{i}" for i in range(LINKS_SCANNED_MAX + 5))
    assert len(links_in(text)) == LINKS_SCANNED_MAX


def test_a_host_is_read_as_a_host_list_names_it() -> None:
    assert host_of("https://Docs.Example.COM:8443/a") == "docs.example.com"
    assert host_of("https://[bad/x") == ""


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://user:pw@a.example.com/x", "userinfo"),
        ("https://a.example.com/x#access_token=abc", "fragment"),
        ("https://a.example.com/x?apikey=abc", "query_key"),
        ("https://a.example.com/x?X-Amz-Signature=abc", "query_key"),
        ("https://a.example.com/x?sessionid=1", "query_key"),
        ("https://a.example.com/s/abcdef", "key_pattern"),
        ("https://a.example.com/x#section-2", ""),
        ("https://a.example.com/x?page=2", ""),
    ],
)
def test_a_link_that_may_carry_a_key_is_a_capability_url(url: str, reason: str) -> None:
    assert capability_reason(url, [re.compile(r"/s/[a-z]+")]) == reason


def test_a_fetched_text_is_cleaned_and_cut() -> None:
    raw = "\r\n  one\r\ntwo\x00\x07\n\n\n\nthree  \n"
    assert clean_text(raw, 100) == "one\ntwo\n\nthree"
    assert clean_text("abcdef", 3) == "abc"


def test_a_page_is_quoted_under_its_url_and_the_time_it_was_read() -> None:
    assert quote_block("https://a.example.com/x", AT, "one\n\ntwo") == (
        "> Unfurled from https://a.example.com/x at 2026-01-14T09:30:00Z\n>\n> one\n>\n> two"
    )


A_URL = "https://a.example.com/1"
B_URL = "https://b.example.com/2"
ITEM = f"item text {A_URL} {B_URL}"  # the links its two pages are quoted for


def _appended() -> tuple[str, Sections]:
    fetched = [(A_URL, AT, "first page"), (B_URL, AT, "b")]
    return append(ITEM, fetched, item_sha256="item", skipped={"over_limit": 1})


def test_sections_follow_the_item_text_which_is_kept_as_it_is() -> None:
    content, sections = _appended()
    assert content.startswith(f"{ITEM}\n\n> Unfurled from {A_URL} at ")
    first, second = sections.sections
    assert content[first.start : first.end] == quote_block(
        "https://a.example.com/1", AT, "first page"
    )
    assert content[first.end : second.start] == "\n\n"
    assert second.end == len(content)
    assert sections.item_text(content) == ITEM
    assert sections.content_sha256 == sha256_text(content)
    assert dict(sections.skipped) == {"over_limit": 1}


def test_stored_sections_read_back_only_over_the_text_they_were_cut_over() -> None:
    content, sections = _appended()
    raw = sections.json(row_sha256="row")
    assert Sections.from_json(raw, content) == sections
    assert Sections.from_json(raw, content + " edited") is None
    assert Sections.from_json("", content) is None
    value = json.loads(raw)
    value["sections"][1]["start"] = value["sections"][0]["start"]  # overlapping
    assert Sections.from_json(json.dumps(value), content) is None


def test_the_item_hash_is_the_rows_only_while_bound_to_its_hash() -> None:
    _, sections = _appended()
    raw = sections.json(row_sha256="row")
    assert Sections.item_for(raw, "row") == "item"
    assert Sections.item_for(raw, "another") is None
    assert Sections.item_for("", "row") is None


def test_an_item_with_no_page_quoted_is_all_item_text() -> None:
    content, sections = append("only text", [], item_sha256="i", skipped={"failed": 1})
    assert content == "only text"
    assert sections.sections == ()
    assert sections.item_text(content) == content


def test_sections_are_carried_over_the_same_text_and_remapped_over_an_edit() -> None:
    content, sections = _appended()
    head = SimpleNamespace(content=content, unfurl_json=sections.json(row_sha256="row"))
    assert carried(head, content) == sections
    assert carried(head, "other") is None
    assert carried(None, content) is None
    assert ranges_of(head) == list(sections.ranges())
    # Three characters removed before both sections move both left.
    moved = sections.remapped(lambda pos, _side: pos - 3, content[3:])
    assert moved.ranges() == tuple((a - 3, b - 3) for a, b in sections.ranges())
    assert moved.content_sha256 == sha256_text(content[3:])
    # An edit that swallows a section drops it.
    end = sections.sections[0].end
    swallowed = sections.remapped(lambda pos, _side: min(pos, end), content)
    assert [s.url for s in swallowed.sections] == ["https://a.example.com/1"]


def _head(content: str, sections: Sections) -> SimpleNamespace:
    return SimpleNamespace(content=content, unfurl_json=sections.json(row_sha256="row"))


def _quoted(text: str, kept: Sections) -> list[str]:
    return [text[a:b] for a, b in kept.ranges()]


def test_a_rewrite_of_the_item_text_moves_every_section_alike() -> None:
    content, sections = _appended()
    # A speaker erasure's rewrite of the item's text moves both sections alike.
    rewritten = "item" + content[len("item text") :]
    kept = carried(_head(content, sections), rewritten)
    assert kept is not None
    assert kept.ranges() == tuple((a - 5, b - 5) for a, b in sections.ranges())
    assert _quoted(rewritten, kept) == _quoted(content, sections)
    assert kept.content_sha256 == sha256_text(rewritten)
    # The text the pages were quoted after is gone: no upload's hash matches it.
    assert kept.item_sha256 == "" and dict(kept.skipped) == {"over_limit": 1}
    assert Sections.item_for(kept.json(row_sha256="row"), "row") is None


def test_an_edit_inside_a_section_keeps_it_and_every_other() -> None:
    """Fails when an edit inside a quoted page drops that page, or one before it, so its
    text reads as the item's own."""
    content, sections = _appended()
    first, second = sections.sections
    edited = content[: first.end - 4] + "PAGES" + content[first.end - 3 :]
    grown = len(edited) - len(content)
    kept = carried(_head(content, sections), edited)
    assert kept is not None and [s.url for s in kept.sections] == [first.url, second.url]
    assert kept.ranges() == (
        (first.start, first.end + grown),
        (second.start + grown, second.end + grown),
    )
    # A person's edit inside the last section keeps it whole, the edit with it.
    content, sections = append(
        ITEM,
        [(first.url, AT, "a"), (second.url, AT, "second page")],
        item_sha256="item",
        skipped={},
    )
    first, second = sections.sections
    last = content.replace("second page", "second, edited page")
    kept = carried(_head(content, sections), last)
    assert kept is not None
    assert kept.ranges() == ((first.start, first.end), (second.start, len(last)))


def test_text_written_after_the_last_section_is_the_items_own() -> None:
    content, sections = _appended()
    appended = content + "\n\nA note of the person who edited it."
    kept = carried(_head(content, sections), appended)
    assert kept is not None and kept.ranges() == sections.ranges()


def test_an_edit_across_sections_keeps_their_text_quoted() -> None:
    """Fails when the text left of a section an edit reaches into from the one before it
    reads as the item's own."""
    content, sections = _appended()
    first, second = sections.sections
    across = content[: first.end - 2] + "--" + content[second.start + 5 :]
    kept = carried(_head(content, sections), across)
    assert kept is not None and [s.url for s in kept.sections] == [first.url]
    assert kept.ranges() == ((first.start, len(across)),)


def test_edits_of_the_item_text_and_a_page_keep_every_page_where_its_header_stands() -> None:
    """Fails when a change that starts in the item's text and ends inside a page drops the
    pages it reaches, so their text reads as the item's own."""
    content, sections = _appended()
    first, second = sections.sections
    both = "the item's text" + content[len("item text") : -1] + "bee"
    kept = carried(_head(content, sections), both)
    assert kept is not None and [s.url for s in kept.sections] == [first.url, second.url]
    assert kept.sections[0].start == both.index("> Unfurled from https://a.example.com/1")
    assert _quoted(both, kept)[0] == _quoted(content, sections)[0]
    assert kept.sections[1].end == len(both)
    assert kept.item_text(both) == "the item's text" + ITEM[len("item text") :]
    # A page whose header the change reaches is dropped, and the page before it, which
    # runs through the change, takes in what is left of it.
    header = both.index("Unfurled from https://b.example.com/2")
    renamed = both[:header] + "Quoted" + both[header + len("Unfurled") :]
    kept = carried(_head(content, sections), renamed)
    assert kept is not None and [s.url for s in kept.sections] == [first.url]
    assert kept.ranges() == ((renamed.index("> Unfurled from"), len(renamed)),)


def test_new_text_that_still_links_a_page_keeps_only_the_tail_it_shares_with_it() -> None:
    """Fails when a writer's new text, sent without the pages but still linking them,
    keeps a section over more than the tail it shares with the last page, or reads that
    tail as the item's own: the two cannot be told apart, and the doubt keeps it external."""
    content, sections = _appended()
    head = _head(content, sections)
    assert carried(head, "other") is None
    assert carried(head, ITEM) is None
    new = f"{ITEM}, edited. {content[-1]}"
    kept = carried(head, new)
    assert kept is not None and [s.url for s in kept.sections] == [B_URL]
    assert _quoted(new, kept) == [" b"]  # the tail both end with


def test_a_page_the_text_no_longer_names_is_not_carried_and_a_block_under_its_header_is() -> None:
    """Fails when a section outlives an edit that left neither its header line nor a link
    to its page, so a tail the new text merely shares with the page stays external text
    naming a URL the text does not state; or when a block an edit left under its header
    is read as the writer's text because the item's text no longer links it."""
    content, sections = _appended()
    head = _head(content, sections)
    assert carried(head, f"item text, edited. {content[-1]}") is None
    # The link to the first page dropped from the item's text, both blocks left: each
    # still quoted where its header stands, its links still leads.
    unlinked = content.replace(f" {A_URL}", "", 1)
    kept = carried(head, unlinked)
    assert kept is not None and [s.url for s in kept.sections] == [A_URL, B_URL]
    assert _quoted(unlinked, kept) == _quoted(content, sections)
    # The first page's header line dropped too: nothing names that page any more.
    first = sections.sections[0]
    header = content.index("\n", first.start) + 1
    unnamed = unlinked.replace(content[first.start : header], "", 1)
    kept = carried(head, unnamed)
    assert kept is not None and [s.url for s in kept.sections] == [B_URL]
    assert _quoted(unnamed, kept) == [_quoted(content, sections)[1]]


def test_a_page_whose_header_an_edit_removes_stays_quoted_with_no_page_before_it() -> None:
    """Fails when what is left of a page whose header line an edit with no map removed,
    in a change that starts in the item's text, reads as the item's own text: with no
    section before it to take it in, its links would gain the item's authority; or when
    the item's text read before it loses characters to a blank line that is not there."""
    page = "Read https://c.example.com/x first."
    item = f"item text {A_URL}"
    content, sections = append(item, [(A_URL, AT, page)], item_sha256="item", skipped={})
    (s,) = sections.sections
    rest = content[s.start :].split("\n", 1)[1]
    edited = "the item" + content[len("item text") : s.start] + rest
    kept = carried(_head(content, sections), edited)
    assert kept is not None and [x.url for x in kept.sections] == [A_URL]
    # The text both end with: the page's rest, from the blank line before it.
    assert _quoted(edited, kept) == [f"\n{rest}"]
    assert kept.ranges() == ((len(edited) - len(rest) - 1, len(edited)),)
    assert kept.item_sha256 == ""
    # No blank line opens the section: the item's text is all that comes before it.
    assert kept.item_text(edited) == f"the item {A_URL}\n"


def test_a_rewrite_that_removes_the_only_link_to_a_page_cuts_the_page() -> None:
    """Fails when a page whose link only a removed passage stated, or the URL its header
    repeats, outlives the rewrite, or when a page whose link a kept passage states loses
    its range or its blank line."""
    item = f"Ana: see {A_URL}\n\nBen: see {B_URL}"
    fetched = [(A_URL, AT, "first page"), (B_URL, AT, "second page")]
    content, sections = append(item, fetched, item_sha256="item", skipped={"failed": 1})
    first, second = sections.sections
    pages = content[len(item) :]
    without_ana = f"[A turn was removed]\n\nBen: see {B_URL}"
    text, kept = rewritten(sections, content, without_ana + pages)
    assert text == without_ana + content[first.end :]
    assert A_URL not in text and "first page" not in text
    assert kept is not None and [s.url for s in kept.sections] == [B_URL]
    assert _quoted(text, kept) == [content[second.start : second.end]]
    assert kept.content_sha256 == sha256_text(text) and dict(kept.skipped) == {"failed": 1}
    without_ben = f"Ana: see {A_URL}\n\n[A turn was removed]"
    text, kept = rewritten(sections, content, without_ben + pages)
    assert text == without_ben + content[len(item) : first.end]
    assert kept is not None and _quoted(text, kept) == [content[first.start : first.end]]
    # No link left: every page cut. The same text: every page kept as it was.
    assert rewritten(sections, content, "[A turn was removed]" + pages) == (
        "[A turn was removed]",
        None,
    )
    assert rewritten(sections, content, content) == (content, sections)


def test_a_rewrite_keeps_a_page_the_text_before_it_did_not_link() -> None:
    """Fails when a rewrite cuts a page whose link the item's own text had lost before
    it, a block left under its header: no removed passage stated that link."""
    item = f"Ana: see {A_URL}\n\nBen: done"
    fetched = [(A_URL, AT, "first page"), (B_URL, AT, "second page")]
    content, sections = append(item, fetched, item_sha256="item", skipped={})
    first, second = sections.sections
    pages = content[len(item) :]
    without_ana = "[A turn was removed]\n\nBen: done"
    text, kept = rewritten(sections, content, without_ana + pages)
    assert text == without_ana + content[first.end :]
    assert kept is not None and [s.url for s in kept.sections] == [B_URL]
    assert _quoted(text, kept) == [content[second.start : second.end]]
    relabelled = "Someone: see " + content[len("Ana: see ") :]
    assert rewritten(sections, content, relabelled)[0] == relabelled


def test_each_chunk_is_marked_with_the_section_it_lies_in() -> None:
    content, sections = _appended()
    first, second = sections.sections
    spans = [(0, 9), (first.start, first.end), (second.start, second.end)]
    assert marks_for(sections, spans) == [
        None,
        UnfurlMark("https://a.example.com/1", AT),
        UnfurlMark("https://b.example.com/2", AT),
    ]
    assert marks_for(None, spans) is None
    assert marks_for(Sections("i", sha256_text(content), ()), spans) is None


def test_served_ranges_move_by_what_the_cuts_before_them_removed() -> None:
    assert served_ranges([(10, 20)], [(0, 4)]) == [(6, 16)]
    assert served_ranges([(10, 20)], [(12, 15)]) == [(10, 17)]
    assert served_ranges([(10, 20)], [(30, 40)]) == [(10, 20)]


def test_sections_rebased_onto_a_served_text_read_back_over_it() -> None:
    content, sections = _appended()
    row = SimpleNamespace(
        content=content, unfurl_json=sections.json(row_sha256="row"), content_sha256="row"
    )
    cut = (5, 10)  # "text " of the item's own text, which a read leaves out
    text = content[: cut[0]] + content[cut[1] :]
    raw = served_json(row, text, [cut])
    assert ranges_of(SimpleNamespace(content=text, unfurl_json=raw)) == served_ranges(
        sections.ranges(), [cut]
    )
    assert Sections.item_for(raw, "row") == "item"
    assert served_json(SimpleNamespace(content=content, unfurl_json=""), text, [cut]) == ""


def test_the_complement_is_the_text_outside_every_range() -> None:
    assert complement([(2, 4), (6, 8)], 10) == [(0, 2), (4, 6), (8, 10)]
    assert complement([(0, 10)], 10) == []


def test_a_held_value_inside_a_section_blanks_once() -> None:
    text = "abcdefghij"
    assert hidden_text.blank_ranges(text, [(2, 8), (4, 6)]) == "ab      ij"


def test_a_section_range_is_one_of_the_rows_ranges() -> None:
    content, sections = _appended()
    row = SimpleNamespace(
        content=content, unfurl_json=sections.json(row_sha256="row"), hidden_json=""
    )
    assert hidden_text.row_ranges(row) == list(sections.ranges())
