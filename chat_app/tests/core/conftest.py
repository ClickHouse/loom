"""The core suite runs on each in-memory platform, and checks each post and Home view it
records: the entry exists, and an entry with a template previews to the posted body from
its vars; a composed answer's messages each fit the platform's limits."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator

import pytest
from adapters import second
from loom_chat_app import inventory, metrics
from loom_chat_app.adapters.testing import MemoryPlatform


@pytest.fixture(params=["testing", second.NAME])
def platform(request: pytest.FixtureRequest) -> Iterator[MemoryPlatform]:
    made = MemoryPlatform() if request.param == "testing" else second.SecondPlatform()
    yield made  # type: ignore[misc]
    for post in made.posts:
        assert post.payload.entry in inventory.ids()
        if post.payload.entry == "answer":
            assert post.payload.omitted == 0
            continue
        shown = inventory.preview(made.name, post.payload.entry, post.payload.vars)
        assert shown == dict(post.payload.body)
    for _, view in made.homes:
        assert inventory.preview(made.name, view.entry, view.vars) == dict(view.body)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """The audience counters, by name, added during the test."""
    seen: Counter[str] = Counter()

    class Recorder:
        def __init__(self, name: str) -> None:
            self.name = name

        def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
            seen[self.name] += amount

    for name in (
        "AUDIENCE_MAP_FALLBACK",
        "AUDIENCE_MISMATCH",
        "WITHHELD_NOTES",
        "DESTINATION_CHANGED",
    ):
        monkeypatch.setattr(metrics, name, Recorder(name))
    return seen


@pytest.fixture
def home_views(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The `loom.chat_app.home_views` results counted during the test."""
    seen: list[str] = []

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            seen.extend([attributes["result"]] * amount)

    monkeypatch.setattr(metrics, "HOME_VIEWS", Recorder())
    return seen
