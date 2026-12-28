"""Whether a stored row's code refs are followed (`namespace_ontology.row_refs_live`): a
follow's only while the term it follows applies here, as the cached snapshot reads it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.app import namespace_ontology


def _snapshot(status: str | None) -> Any:
    terms = {("entity_type", "invoice"): SimpleNamespace(status=status)} if status else {}
    return SimpleNamespace(terms=SimpleNamespace(get=lambda kind, name: terms.get((kind, name))))


@pytest.mark.parametrize(
    ("stored", "inherited", "live"),
    [
        ("accepted", None, True),
        ("unused", None, True),
        ("pending", None, False),
        ("tombstoned_follows", "accepted", False),
        ("follows", "accepted", True),
        # the org retired the term this namespace follows, or the snapshot lost it
        ("follows", "tombstoned", False),
        ("follows", None, False),
    ],
)
async def test_a_follows_refs_are_live_while_the_term_it_follows_applies(
    monkeypatch: pytest.MonkeyPatch, stored: str, inherited: str | None, live: bool
) -> None:
    """Fails when the refs of a follow of a term the org retired stay followed, which keeps
    its rows live and its stale refs on the worklist after the term applies nowhere here."""
    reads: list[tuple[str, str]] = []

    async def load_snapshot(org: str, namespace: str) -> Any:
        reads.append((org, namespace))
        return _snapshot(inherited)

    monkeypatch.setattr(namespace_ontology, "load_snapshot", load_snapshot)
    got = await namespace_ontology.row_refs_live(
        "acme", "billing", "entity_type", "invoice", stored
    )
    assert got is live
    # only a follow asks the snapshot
    assert reads == ([("acme", "billing")] if stored == "follows" else [])
