"""The sketch chooses chronological turns and divides one text budget among them."""

from server.knowledge.domain.conversation_sketch import sketch


def test_empty_and_single_turn_ranges() -> None:
    assert sketch([], 40) == []
    assert sketch([("user", "hello")], 40) == [(0, 5)]
    assert sketch([("assistant", "x" * 60)], 40) == [(0, 40)]


def test_anchors_survive_duplicates_and_a_tight_budget() -> None:
    turns = [("user", "same " * 12), ("assistant", "retry"), ("assistant", "same " * 12)]
    assert sketch(turns, 40) == [(0, 20), (2, 20)]
    turns[0] = ("user", "why?")
    assert sketch(turns, 40) == [(0, 4), (2, 36)]


def test_opening_user_and_closing_take_priority_over_retries() -> None:
    turns = [
        ("assistant", "ready"),
        ("user", "run the build before release"),
        ("assistant", "tests failed while reading the configuration file"),
        ("user", "retry"),
        ("assistant", "Tests failed while reading the configuration file!"),
        ("user", "retry"),
        ("assistant", "the build passed after editing the file"),
        ("assistant", "the build passed after editing the file"),
    ]
    assert [i for i, _ in sketch(turns, 2000)] == [1, 2, 3, 7]


def test_even_spacing_is_repeatable_and_spends_at_most_the_budget() -> None:
    turns = [("user", f"step {i} " + "界" * 300) for i in range(1000)]
    chosen = sketch(turns, 480)
    assert chosen == [(0, 120), (333, 120), (666, 120), (999, 120)]
    for budget in (40, 41, 359, 480, 2000, 8000):
        result = sketch(turns, budget)
        assert result == sketch(turns, budget)
        assert result[0][0] == 0 and result[-1][0] == 999
        assert sum(cut for _, cut in result) == budget
        assert [i for i, _ in result] == sorted({i for i, _ in result})
