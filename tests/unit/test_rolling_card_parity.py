"""A Drive source's window and the revocation purge's check of it agree.

A removal and a refused token queue a source's purge by its window (`rolling.rolling_of`),
and the purge reads the source's mode again (`revocation_purge.is_rolling`) when it queues
and before each walk. A defect these fail on: a source whose sync writes its copies under a
window that the purge reads as not rolling, so its entry ends `not_rolling` and the copies
outlive what the terms allow; a card that computes another window than the one the sync
writes; an attestation that sets no window read as rolling.
"""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.sharing import PERSONAL_PREFIX
from server.knowledge.app import catalog, contract_view
from server.knowledge.app import revocation_purge as rp
from server.knowledge.domain import rolling
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.removals import MECHANISM_OF_CAUSE
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource

ATTESTED = {"terms_attestation": {"at": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}}


def _drive(**changed: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "docs",
        "name": "decks",
        "kind": "gdrive",
        "source_id": "s-1",
        "config": {"folder_ids": ["f1"]},
        "items": [],
    }
    return KnowledgeSource(**(fields | changed))


SHAPES = {
    "shared": _drive(),
    "shared, 10 days": _drive(kind_options={"rolling_days": 10}),
    "attested, 60 days": _drive(kind_options={**ATTESTED, "rolling_days": 60}),
    "mirrored": _drive(access=MIRRORED_ACCESS),
    "connected": _drive(credential_mode="connected", owner_subject="u-1"),
    "crawl": _drive(credential_mode="crawl"),
}


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The rung every card computes, and how many times the cards were read."""
    state: dict[str, Any] = {"rung": "index", "reads": 0}

    async def computed(org: str, ns: str, srcs: Sequence[KnowledgeSource]) -> dict[str, Any]:
        state["reads"] += 1
        return {s.source_id: SimpleNamespace(name=state["rung"]) for s in srcs}

    monkeypatch.setattr(catalog, "computed_rungs", computed)
    return state


@pytest.mark.parametrize("shape", sorted(SHAPES))
async def test_every_source_under_a_window_is_rolling_to_the_purge(
    card: dict[str, Any], shape: str
) -> None:
    """A shared source's card computes a lower rung while a release does not prove its
    words, and its sync still keeps each copy only for the window: the purge's check
    follows the window, not the card."""
    src = SHAPES[shape]
    assert rolling.rolling_of(src) is not None
    assert await rp.is_rolling(src) is True
    assert card["reads"] == 0


async def test_an_attested_source_without_a_window_is_left_to_its_card(
    card: dict[str, Any],
) -> None:
    src = _drive(kind_options=ATTESTED)
    assert rolling.rolling_of(src) is None
    assert await rp.is_rolling(src) is False
    card["rung"] = "rolling"
    assert await rp.is_rolling(src) is True
    assert card["reads"] == 2


@pytest.mark.parametrize(
    "options",
    [{}, {"rolling_days": 10}, {**ATTESTED, "rolling_days": 60}, ATTESTED],
    ids=["default", "10 days", "attested, 60 days", "attested"],
)
@pytest.mark.parametrize(
    "where",
    [
        {"credential_mode": "connected", "owner_subject": "u-1"},
        {"namespace": PERSONAL_PREFIX + "ada"},
    ],
    ids=["connected", "personal"],
)
def test_a_card_that_proves_its_words_computes_the_window_the_sync_writes(
    options: dict[str, Any], where: dict[str, Any]
) -> None:
    """Where a card's words reach the rung (a person's credential or namespace, which
    needs no team credential's proof), it computes the window the source's sync writes
    under, and an attestation that sets none computes `index`."""
    src = _drive(kind_options=options, **where)
    computed = contract_view.rung_of(catalog._card_mode(src, None, None).computed)
    assert computed == (rolling.rung_of(src) or Rung("index"))


def test_a_removal_s_records_are_decided_by_the_removal() -> None:
    assert MECHANISM_OF_CAUSE["source_removed"] == "source_removed"
    assert MECHANISM_OF_CAUSE["credential_revoked"] == "revocation"
