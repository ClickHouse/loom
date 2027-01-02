"""Unit tests for query-aware chunk passage trimming and dedup.

A chunk that fits the context budget is returned unchanged. A longer chunk
is cut on speaker-turn or blank-line boundaries, and a label stays on its
record. The dedup drops a chunk whose passage is near-identical to a
higher-ranked item already in the pool.

The gold answer span and its speaker tag survive every trim, and the
only-carrier of an entity is not deduped.
"""

from __future__ import annotations

from server.memory.domain.context_block import DEFAULT_BLOCK_TOKEN_BUDGET
from server.memory.domain.passage_trim import (
    _content_token_set,
    is_near_duplicate,
    token_set_is_near_duplicate,
    trim_chunk_excerpt,
)

# A realistic over-budget transcript chunk (multi-turn, speaker-marked).
_PILSNER_CHUNK = (
    "[user] I've never made a lamb stew before. Do you have any "
    "recommendations for a good type of beer to use in the recipe? I want "
    "something authentic to the region and not too overpowering for the dish.\n"
    "[assistant] I don't have personal preferences, but in general, it's "
    "recommended to use a light or medium-bodied beer for this recipe to "
    "avoid overpowering the flavors of the lamb and spices. A Pilsner or "
    "lager would work well, but you can also use a local beer from Ancash to "
    "give the dish a more authentic touch. Ultimately it comes down to your "
    "personal preference.\n"
    "[user] I'll definitely try this recipe with a Pilsner. Is there "
    "anything else I should know before I start cooking the seco de cordero?"
)


def test_under_budget_passthrough() -> None:
    short = "[assistant] Jaipur Rugs is a private company."
    assert trim_chunk_excerpt(short, "what company") == short


def test_empty_inputs() -> None:
    assert trim_chunk_excerpt("", "query") == ""
    # No query signal: cannot score units, so keep the excerpt unchanged
    # rather than trim arbitrarily and risk dropping the answer.
    assert trim_chunk_excerpt(_PILSNER_CHUNK, "") == _PILSNER_CHUNK


def test_a_chunk_under_the_context_budget_stays_whole() -> None:
    # Longer than a small per-chunk slice, and still under the context budget.
    assert (
        trim_chunk_excerpt(_PILSNER_CHUNK, "what beer to use in the lamb recipe") == _PILSNER_CHUNK
    )


def test_an_over_budget_chunk_keeps_the_matching_turn_whole() -> None:
    # The assistant turn is several sentences. The cut is the turn, not the
    # sentence around "Pilsner".
    out = trim_chunk_excerpt(_PILSNER_CHUNK, "pilsner beer for the lamb", budget_tokens=40)
    assert "light or medium-bodied beer" in out
    assert "A Pilsner or lager would work well" in out
    assert "Ultimately it comes down to your personal preference." in out
    assert out.startswith("[assistant]")
    assert len(out) < len(_PILSNER_CHUNK)


def test_gold_span_survives_trim() -> None:
    # The gold-answer phrase ("try this recipe with a Pilsner") must survive
    # when the query targets it.
    out = trim_chunk_excerpt(_PILSNER_CHUNK, "what beer will I try the recipe with")
    assert "Pilsner" in out


def test_speaker_marker_preserved() -> None:
    out = trim_chunk_excerpt(_PILSNER_CHUNK, "what beer to use")
    # Whatever turn(s) survive, they carry a speaker tag — attribution is
    # never dropped to a bare sentence fragment.
    assert "[user]" in out or "[assistant]" in out


def test_no_mid_attribution_cut() -> None:
    # Every kept line that has content should begin with a speaker marker (or
    # be a windowed continuation glued to a marker'd turn). Assert no kept
    # line is an attribution-less fragment of a turn that *had* a marker.
    out = trim_chunk_excerpt(_PILSNER_CHUNK, "beer recommendation pilsner")
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        # Each non-empty line of the windowed output is a full turn and must
        # carry its speaker tag.
        assert line.startswith("["), f"line lost its speaker tag: {line!r}"


def test_a_record_with_no_boundary_stays_whole() -> None:
    # One turn and no blank line. Even under a budget the turn exceeds, the
    # password sentence is not lifted out of the record around it.
    long_turn = (
        "[assistant] "
        + " ".join(f"Sentence number {i} about miscellaneous topics here." for i in range(40))
        + " The secret password is hunter2 and that is the key fact."
    )
    out = trim_chunk_excerpt(long_turn, "what is the secret password", budget_tokens=40)
    assert out == long_turn
    assert out.startswith("[assistant]")
    assert "Sentence number 0" in out and "hunter2" in out


def test_a_labelled_record_stays_intact_when_the_chunk_is_cut() -> None:
    record = (
        "The pacing drags in the middle, but the ending lands and the score helps. "
        "The middle act repeats one joke.\n"
        "Label: mixed"
    )
    other = "A delightful comedy with sharp dialogue from the first scene.\nLabel: positive"
    filler = "Unrelated note about the weather and the commute home. " * 40
    chunk = f"{record}\n\n{other}\n\n{filler}"
    out = trim_chunk_excerpt(chunk, "how was the pacing in the middle", budget_tokens=80)
    assert "The pacing drags in the middle, but the ending lands" in out
    assert "The middle act repeats one joke." in out
    assert out.index("ending lands") < out.index("Label: mixed")
    assert "weather" not in out
    if "Label: positive" in out:
        assert "A delightful comedy" in out


def test_a_label_paragraph_stays_with_its_record() -> None:
    chunk = (
        "The pacing drags in the middle, but the ending lands.\n\n"
        "Label: mixed\n\n"
        "A delightful comedy with sharp dialogue from the opening scene.\n\n"
        "Label: positive\n\n" + "Unrelated note about the weather and the commute home. " * 40
    )
    out = trim_chunk_excerpt(chunk, "how was the pacing in the middle", budget_tokens=30)
    assert "The pacing drags in the middle, but the ending lands.\nLabel: mixed" in out
    assert "Label: positive" not in out
    assert "weather" not in out


def test_a_chunk_over_the_context_budget_is_cut_on_blank_lines() -> None:
    match = (
        "The pacing drags in the middle, but the ending lands and the score helps. "
        "The middle act repeats one joke.\n"
        "Label: mixed"
    )
    other = ("A note about something else entirely and at some length. " * 20).strip()
    chunk = "\n\n".join([match, *([other] * 30)])
    assert len(chunk) // 4 > DEFAULT_BLOCK_TOKEN_BUDGET
    out = trim_chunk_excerpt(chunk, "how was the pacing in the middle")
    assert match in out
    assert len(out) < len(chunk)
    assert "Label: mixed" in out and out.index("joke.") < out.index("Label: mixed")


def test_a_chunk_over_a_small_slice_and_under_the_context_budget_stays_whole() -> None:
    record = (
        "The pacing drags in the middle, but the ending lands and the score helps.\n"
        "Label: mixed\n\n"
    )
    filler = ("The weather was fine and the commute was long. " * 8 + "\n\n") * 6
    chunk = record + filler
    assert len(chunk) // 4 > 260
    assert trim_chunk_excerpt(chunk, "how was the pacing in the middle") == chunk


def test_budget_is_soft_for_answer_bearing_turn() -> None:
    # A single best turn that itself exceeds the budget but has no internal
    # sentence boundaries is kept whole rather than cut mid-span.
    one_sentence_turn = "[assistant] " + "word " * 200 + "Pilsner"
    out = trim_chunk_excerpt(one_sentence_turn, "pilsner beer")
    assert "Pilsner" in out
    assert out.startswith("[assistant]")


def test_window_includes_adjacent_turn() -> None:
    # Best turn + at least one adjacent turn (window) when budget allows.
    chunk = (
        "[user] Tell me about the meeting.\n"
        "[assistant] The meeting is at noon in room 5.\n"
        "[user] Thanks, I'll be there at noon.\n"
        "[assistant] Great, see you then in room 5.\n"
    ) * 3  # repeat to push over budget
    out = trim_chunk_excerpt(chunk, "where is the meeting room")
    assert "room 5" in out


# --- dedup ------------------------------------------------------------------


def test_near_dup_dropped() -> None:
    a = "[assistant] The capital of France is Paris and it is on the Seine."
    b = "[assistant] The capital of France is Paris and it is on the Seine river."
    assert is_near_duplicate(b, a) is True


def test_unique_kept() -> None:
    a = "[assistant] The capital of France is Paris."
    b = "[user] My favorite movie is the Soviet cartoon Nu pogodi."
    assert is_near_duplicate(b, a) is False


def test_dedup_never_drops_sole_answer_carrier() -> None:
    # A chunk that adds the answer entity the kept item lacks is NOT a
    # near-duplicate even if it shares boilerplate framing.
    kept = "[assistant] Here are some recommendations for you to consider today."
    candidate = (
        "[assistant] Here are some recommendations: the website Mindful.org "
        "offers free guided meditation exercises."
    )
    assert is_near_duplicate(candidate, kept) is False


def test_tiny_passages_never_dedup() -> None:
    # Too few tokens to be confident two short passages are the same evidence.
    assert is_near_duplicate("yes okay", "yes okay sure") is False


def test_containment_drops_subset() -> None:
    kept = (
        "[assistant] Jessica Poole (@jessica_poole_jewellery) is a UK-based "
        "jewelry designer who handcrafts bespoke rings."
    )
    candidate = "[assistant] Jessica Poole is a UK-based jewelry designer."
    # candidate's tokens are essentially a subset of the kept item.
    assert is_near_duplicate(candidate, kept) is True


def test_token_set_variant_matches_string_variant() -> None:
    # The pre-tokenized comparator (used by the O(n^2) dedup pool to avoid
    # re-tokenizing both sides on every pairwise call) must make the exact same
    # near-duplicate decision as the string-level helper.
    cases = [
        # (candidate, kept)
        (
            "Jessica Poole UK jewelry designer unusual gemstones rings",
            "Jessica Poole UK jewelry designer unusual gemstones rings timeless",
        ),
        (
            "Jessica Poole UK jewelry designer",
            "hiking trails mountains winter season completely unrelated text here",
        ),
        (
            "[assistant] Jessica Poole is a UK-based jewelry designer",
            "[assistant] Jessica Poole (@jessica_poole_jewellery) UK-based jewelry "
            "designer handcrafts bespoke rings",
        ),
        ("yes okay", "yes okay sure"),  # tiny — never dedup
        ("", "anything"),
    ]
    for cand, kept in cases:
        str_decision = is_near_duplicate(cand, kept)
        set_decision = token_set_is_near_duplicate(
            _content_token_set(cand), _content_token_set(kept)
        )
        assert str_decision == set_decision, (cand, kept)


def test_token_set_near_duplicate_avoids_union_allocation_and_matches_jaccard() -> None:
    class _NoUnionSet(set[str]):
        def __or__(self, other: object) -> set[str]:
            raise AssertionError("union set allocation is unnecessary")

        def __ror__(self, other: object) -> set[str]:
            raise AssertionError("union set allocation is unnecessary")

    # 4 shared, 1 only in candidate, 0 only in kept -> containment 4/5 = 0.8 (< 0.9),
    # Jaccard 4/5 = 0.8 (>= 0.8) -> duplicate without union allocation.
    base = {"alpha", "beta", "gamma", "delta"}
    c_exact = _NoUnionSet(base | {"only_c"})
    k_exact = _NoUnionSet(base)
    assert token_set_is_near_duplicate(c_exact, k_exact) is True

    # 4 shared, 1 only in candidate, 1 only in kept -> containment 4/5 = 0.8,
    # Jaccard 4/6 = 0.667 (< 0.8) -> distinct without union allocation.
    k_below = _NoUnionSet(base | {"only_k"})
    assert token_set_is_near_duplicate(c_exact, k_below) is False

    # Disjoint sets with >= 4 tokens -> distinct without union allocation.
    assert (
        token_set_is_near_duplicate(
            _NoUnionSet({"a", "b", "c", "d"}),
            _NoUnionSet({"e", "f", "g", "h"}),
        )
        is False
    )
