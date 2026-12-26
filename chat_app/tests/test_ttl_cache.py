"""The checks' cache: an entry ends a fixed time after it was put, and past its size
the oldest entry goes first."""

from __future__ import annotations

from loom_chat_app.ttl_cache import TtlCache


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_an_entry_ends_its_time_after_it_was_put() -> None:
    clock = Clock()
    cache: TtlCache[str, int] = TtlCache(600, 10, clock=clock)
    cache.put("a", 1)
    clock.now += 599
    assert cache.get("a") == 1
    clock.now += 1
    assert cache.get("a") is None
    cache.put("a", 2)  # put again: its time starts again
    clock.now += 599
    assert cache.get("a") == 2


def test_past_its_size_the_oldest_entry_goes_and_ended_ones_are_dropped() -> None:
    clock = Clock()
    cache: TtlCache[str, int] = TtlCache(600, 2, clock=clock)
    cache.put("a", 1)
    cache.put("b", 2)
    cache.put("c", 3)
    assert (cache.get("a"), cache.get("b"), cache.get("c")) == (None, 2, 3)
    clock.now += 600
    cache.put("d", 4)
    assert list(cache._entries) == ["d"]
