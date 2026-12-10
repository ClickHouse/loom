"""An erasure's Postgres step removes its scope in pages of at most
`pg_erasure_page_rows` heads and revisions, a user's dependents in the page with the
rows that fed them. Each id counts its head and its revisions."""

from __future__ import annotations

from server.erasure.store import steps_pg
from server.settings import Settings
from server.settings._live import is_live


def test_the_cut_is_the_longest_prefix_within_the_limit() -> None:
    candidates = [("a", 1), ("b", 5), ("c", 1)]
    assert steps_pg._within(candidates, 4) == ["a"]
    assert steps_pg._within(candidates, 8) == ["a", "b"]
    assert steps_pg._within(candidates, 100) == ["a", "b", "c"]
    assert steps_pg._within([], 4) == []


def test_a_memory_with_more_revisions_than_the_limit_is_a_page_of_its_own() -> None:
    assert steps_pg._within([("a", 10), ("b", 0)], 4) == ["a"]


def test_a_user_page_takes_the_dependents_first() -> None:
    cut = [("a", 1), ("b", 1)]
    assert steps_pg._page([("d", 1)], cut, 6) == (["d"], ["a", "b"])
    # Trimmed: b waits for a later page.
    assert steps_pg._page([("d", 3)], cut, 6) == (["d"], ["a"])
    # The dependents alone pass the limit: none of the user's rows.
    assert steps_pg._page([("d", 7)], cut, 6) == (["d"], [])
    assert steps_pg._page([("d", 2), ("e", 2)], cut, 4) == (["d"], [])
    assert steps_pg._page([], cut, 6) == ([], ["a", "b"])


def test_the_page_size_is_a_live_setting_of_2000_rows() -> None:
    field = Settings.model_fields["pg_erasure_page_rows"]
    assert field.default == 2000
    assert is_live(field)
    assert any(getattr(m, "ge", None) == 1 for m in field.metadata)
