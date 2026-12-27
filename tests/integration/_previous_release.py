"""The client builds of the release already out (`tests/fixtures/previous_release.json`),
for a case that sends its requests as that release's client does."""

from __future__ import annotations

import json
from pathlib import Path

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "previous_release.json"


def previous_build(client: str) -> str:
    """The `X-Loom-SDK` value of `client`'s build in the release already out."""
    return f"{client}/{json.loads(_FIXTURE.read_text())['clients'][client]}"
