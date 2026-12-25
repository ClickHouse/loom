"""The core suite runs on each in-memory platform, and checks each post it records: the
post's entry exists, and its entry, vars and header preview to the posted body."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from adapters import second
from loom_chat_app import inventory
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
