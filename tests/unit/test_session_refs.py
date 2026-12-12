"""Session refs, phrase patterns, excerpts, labels and fusion (server.knowledge.domain.session_refs)."""

from __future__ import annotations

import re

import pytest

from server.knowledge.domain.session_refs import (
    NO_SESSION,
    RRF_K,
    by_label,
    excerpt,
    format_ref,
    parse_ref,
    phrase_pattern,
    rrf,
)


@pytest.mark.parametrize("sid", ["t-1", "a#b", "50%/x y", "ü" * 10])
def test_a_ref_round_trips(sid: str) -> None:
    ref = format_ref(sid, 7)
    assert ref.startswith("session:") and ref.endswith("#7")
    parsed = parse_ref(ref)
    assert (parsed.session_id, parsed.turn) == (sid, 7)


@pytest.mark.parametrize(
    "ref", ["t-1#2", "session:t-1", "session:#2", "session:t-1#0", "session:t-1#x"]
)
def test_parse_ref_refuses_what_format_ref_cannot_write(ref: str) -> None:
    with pytest.raises(ValueError):
        parse_ref(ref)


@pytest.mark.parametrize("sid", ["-", "%2D"])
def test_parse_ref_refuses_sentinel(sid: str) -> None:
    with pytest.raises(ValueError, match=re.escape(NO_SESSION)):
        parse_ref(f"session:{sid}#1")


def test_parse_ref_refuses_a_session_id_past_the_bound() -> None:
    with pytest.raises(ValueError, match="too long"):
        parse_ref(format_ref("x" * 257, 1))


def test_a_phrase_matches_its_words_in_order_at_word_bounds() -> None:
    pattern = phrase_pattern("  Connection  RESET ")
    assert pattern == r"\bconnection\s+reset\b"
    assert re.search(pattern, "the connection\n reset again")
    assert not re.search(pattern, "the connection preset")
    assert not re.search(pattern, "reset connection")
    # punctuation is literal, and an end that is not a word character takes no boundary
    assert phrase_pattern("v1.2 (beta)") == r"\bv1\.2\s+\(beta\)"
    assert phrase_pattern("   ") == ""


def test_rrf_sums_weighted_reciprocal_ranks() -> None:
    scores = rrf([(["a", "b"], 1.0), (["b", "c"], 0.5)])
    assert scores["a"] == pytest.approx(1 / (1 + RRF_K))
    assert scores["b"] == pytest.approx(1 / (2 + RRF_K) + 0.5 / (1 + RRF_K))
    assert scores["c"] == pytest.approx(0.5 / (2 + RRF_K))


def test_an_excerpt_is_centred_on_the_first_needle_it_holds() -> None:
    text = "start " + "x " * 200 + "the ECONNRESET came back " + "y " * 200 + "end"
    out = excerpt(text, ["", "econnreset", "start"], 40)
    assert out.startswith("…") and out.endswith("…")
    assert "ECONNRESET" in out and len(out) == 42
    # whitespace runs print as one space; a short turn is whole
    assert excerpt("a\n\n  b", ["b"], 40) == "a b"
    # no needle found (a meaning hit): the head
    assert excerpt(text, ["absent"], 10) == "start x x …"
    # a match near the end keeps the window inside the text
    assert excerpt(text, ["end"], 10).endswith("y y end")


def test_by_label_names_who_said_a_turn() -> None:
    mine = ["human:me@x"]
    assert by_label("human:me@x", mine, own=False, creators={}) == ""
    # a turn written before writers were recorded: the owner's in an own namespace
    assert by_label("", mine, own=True, creators={}) == ""
    assert by_label("", mine, own=False, creators={}) == "unknown"
    assert by_label("human:ben@x", mine, own=False, creators={}) == "ben@x"


def test_by_label_names_token_creator() -> None:
    label = by_label("process:sa:tok", [], own=False, creators={"process:sa:tok": "ben@x"})
    assert label == "ben@x(token)"
