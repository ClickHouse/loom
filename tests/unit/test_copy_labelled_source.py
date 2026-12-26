"""No fork or document move is made out of a namespace with a default label
(`namespace_labels.refuse_labelled_source`): the fork or the moved document carries no
label, so it would serve the source's rows to the destination's readers who do not hold
it. With auth off every caller reads every namespace: nothing is refused and no label
state is read. A copy computes its own label instead (`test_copy_labels.py`).
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import grant_cache
from server.settings import settings


@pytest.fixture
def labels(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The org's label state: each namespace's default label (`default`), and each read
    of it (`reads`)."""
    state = SimpleNamespace(default={}, reads=0)

    async def load(org: str) -> namespace_labels._OrgState:
        state.reads += 1
        rows = [{"namespace": n, "default_label": k} for n, k in state.default.items()]
        return namespace_labels._state_of(rows)

    grant_cache.clear()
    monkeypatch.setattr(namespace_labels, "_load", load)
    yield state
    grant_cache.clear()


async def test_with_auth_off_nothing_is_refused_and_no_label_state_is_read(
    labels: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    labels.default = {"A": ["k"]}
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    await namespace_labels.refuse_labelled_source("o", "A", "b")
    assert labels.reads == 0
