"""An erasure's Postgres step removes its scope in pages of at most
`pg_erasure_page_rows` heads and revisions, a user's dependents in the page with the
rows that fed them. Each id counts its head and its revisions."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import steps_pg
from server.settings import settings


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


async def test_each_run_reads_the_page_size_anew(monkeypatch: pytest.MonkeyPatch) -> None:
    limits: list[int] = []

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[None]:
        yield None

    async def page(*args: Any) -> tuple[int, list[float], bool]:
        limits.append(args[-1])
        return 0, [], True

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "_erase_page", page)
    for rows in (3, 7):
        monkeypatch.setattr(settings, "pg_erasure_page_rows", rows)
        await steps_pg._erase_once("o", ["ns"], None)
    assert limits == [3, 7]


@pytest.mark.parametrize(
    ("read_ms", "write_s", "retries", "expected"),
    [
        (100_000, 60.0, 2, 290_000),  # one read, three attempts of a 60 s insert, 10 s more
        (0, 60.0, 2, 0),  # reads unbounded: no idle limit
        (100_000, 0.0, 2, 0),  # writes unbounded: no idle limit
    ],
)
def test_a_page_may_sit_idle_across_one_read_and_one_twin_insert(
    monkeypatch: pytest.MonkeyPatch, read_ms: int, write_s: float, retries: int, expected: int
) -> None:
    from server.core import ch

    monkeypatch.setattr(pg, "idle_across_ch_read_ms", lambda: read_ms)
    monkeypatch.setattr(ch, "class_timeout_s", lambda cls: {"write": write_s}[cls])
    monkeypatch.setattr(settings, "ch_replica_bound_retries", retries)
    assert steps_pg._page_idle_ms() == expected
