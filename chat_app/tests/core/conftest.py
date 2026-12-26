"""The core suite runs on each in-memory platform, and checks each post it records: the
post's entry exists, and its entry, vars and header preview to the posted body."""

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
        shown = inventory.preview(
            made.name, post.payload.entry, post.payload.vars, header=post.payload.header
        )
        assert shown == dict(post.payload.body)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """The audience counters, by name, added during the test."""
    seen: Counter[str] = Counter()

    class Recorder:
        def __init__(self, name: str) -> None:
            self.name = name

        def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
            seen[self.name] += amount

    for name in ("AUDIENCE_MAP_FALLBACK", "AUDIENCE_MISMATCH", "WITHHELD_NOTES"):
        monkeypatch.setattr(metrics, name, Recorder(name))
    return seen
