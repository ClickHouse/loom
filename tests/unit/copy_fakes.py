"""Copies with no label, for the tests of `memory.copy_to` and `memory.cross_promote` that
check something other than a copy's label: `test_copy_labels.py` checks the label."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app import copy_ops, labels
from server.memory.domain.labels import Pair


def unlabelled_copies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every copy unlabelled, as with auth off, into a destination that holds no version of
    its key: `copy_ops._shared_label` answers no label and the user '-', and
    `labels.key_pair` answers no version under either name."""

    async def unlabelled(*_: Any) -> tuple[None, str]:
        return None, "-"

    async def no_versions(*_: Any, **__: Any) -> Pair[Any]:
        return Pair(None, (), ())

    monkeypatch.setattr(copy_ops, "_shared_label", unlabelled)
    monkeypatch.setattr(labels, "key_pair", no_versions)
