"""`unlabelled_copies` answers a copy's label as none, filed under the user '-', and its
key as holding no version under either name, whatever the copy and the destination."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import copy_ops, labels
from server.memory.store import Identity, MemoryRow
from tests.unit.copy_fakes import unlabelled_copies


def _source() -> MemoryRow:
    return MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace="a",
        agent="x",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="the fact",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 9, 12, tzinfo=UTC),
        expires_at=None,
    )


async def test_a_copy_is_unlabelled_into_a_destination_that_holds_no_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unlabelled_copies(monkeypatch)
    for op in ("memory.copy_to", "memory.cross_promote"):
        assert await copy_ops._shared_label("o", _source(), "b", op) == (None, "-")
    identity = Identity(org="o", namespace="b", agent="x", user_id="-", session_id="-")
    pair = await labels.key_pair(identity, "k", scope=WHOLE_NAMESPACE)
    assert (pair.served, pair.hidden, pair.live) == (None, (), ())
