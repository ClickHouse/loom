"""The keys a search that names a key kind looks up (`exact_keys.kind_keys`): each term of
the query under each key kind, digits alone included, lowercased as a key output stores
its value, each once and bounded, the terms holding a digit or a mark first; `query_keys`
still sends no digit-only term. A defect these fail on: a number never looked up under
its key kind, a key that keeps a sentence's last dot or a capital no stored key holds,
more keys than the leg's parameter takes, a code at the end of a long question cut for
its words, a kind key the leg's bound cuts for the query's own keys, and digits sent to
the exact-key leg for every question."""

from __future__ import annotations

from server.knowledge.domain.exact_keys import MAX_QUERY_KEYS, kind_keys, leg_keys, query_keys


def test_digit_term_makes_a_kind_key() -> None:
    assert kind_keys("error 62", ["error_code"]) == ["error_code:62", "error_code:error"]


def test_terms_are_lowercased_as_stored_values_are() -> None:
    assert kind_keys("E62", ["error_code"]) == ["error_code:e62"]
    assert kind_keys("E62 e62", ["error_code"]) == ["error_code:e62"]


def test_a_sentences_last_dot_is_left_out_and_inner_marks_kept() -> None:
    assert kind_keys("failed at 62.", ["error_code"]) == [
        "error_code:62",
        "error_code:failed",
        "error_code:at",
    ]
    assert kind_keys("v1.2-rc a/b:c", ["release"]) == ["release:v1.2-rc", "release:a/b:c"]


def test_each_term_under_each_kind_in_the_order_written() -> None:
    assert kind_keys("62 7", ["error_code", "ticket"]) == [
        "error_code:62",
        "ticket:62",
        "error_code:7",
        "ticket:7",
    ]


def test_a_kind_sent_twice_gives_each_key_once() -> None:
    assert kind_keys("62 7", ["error_code", "error_code"]) == ["error_code:62", "error_code:7"]


def test_bound_is_max_query_keys() -> None:
    query = " ".join(str(n) for n in range(MAX_QUERY_KEYS + 10))
    got = kind_keys(query, ["error_code"])
    assert len(got) == MAX_QUERY_KEYS and got[0] == "error_code:0"


def test_the_bound_cuts_words_before_codes_and_marked_terms() -> None:
    # 3 kinds and 13 terms: 39 keys, past the bound, with the code written last.
    question = "why did the nightly deploy of the billing service stop on run_id with 62"
    got = kind_keys(question, ["error_code", "ticket", "release"])
    assert len(got) == MAX_QUERY_KEYS
    assert got[:6] == [
        "error_code:62",
        "ticket:62",
        "release:62",
        "error_code:run_id",
        "ticket:run_id",
        "release:run_id",
    ]
    assert got[6:9] == ["error_code:why", "ticket:why", "release:why"]
    assert "error_code:with" not in got


def test_no_kind_or_no_term_gives_no_key() -> None:
    assert kind_keys("62", []) == []
    assert kind_keys("", ["error_code"]) == kind_keys(" ?! ", ["error_code"]) == []


def test_query_keys_unchanged_for_digits() -> None:
    assert query_keys("62") == []


def test_the_leg_ranks_the_kind_keys_first_within_its_bound() -> None:
    kinds = kind_keys("orders_daily 62", ["error_code"])
    assert leg_keys("orders_daily 62", kinds) == [
        "error_code:62",
        "error_code:orders_daily",
        "orders_daily",
    ]
    many = " ".join(f"t_{n}" for n in range(MAX_QUERY_KEYS))
    got = leg_keys(many, ["error_code:62"])
    assert len(got) == MAX_QUERY_KEYS and got[0] == "error_code:62"
    assert leg_keys("orders_daily") == query_keys("orders_daily")
