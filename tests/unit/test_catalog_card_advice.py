"""A catalogue card's mode advice as each reader sees it: the moves of the newest generation
that still apply, their figures to an admin alone, Apply to a namespace admin alone, and
each move's `to` a value `knowledge.source.update` takes unchanged."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from server.knowledge.api.models_catalog import KnowledgeCatalogInput, KnowledgeCatalogOutput
from server.knowledge.api.models_contract import RungChoice
from server.knowledge.app import catalog
from server.knowledge.domain import modes
from server.knowledge.domain.mode_advice import Advice, Move, advice_json
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.source_contract import Terms
from tests.unit import test_catalog_cards as cards
from tests.unit.test_mode_advice_app import _standing

SRC = cards.SHARED
READ = cards.WRITTEN - timedelta(days=2)  # when the stored generation's figures were read
PROMOTE = Move(
    "documents",
    Rung("live"),
    Rung("rolling", days=28),
    "promote_index",
    ("reads_high", "latency_over_share", "capped_by_terms"),
    {"live_calls_per_day": 60.0, "live_p95_share": 0.6},
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> cards._World:
    """One chat source with a stored card, read at `live` with terms that keep copies 28
    days, and an advice generation of one move."""
    w = cards._World({cards.NS: [SRC]}, []).install(monkeypatch)
    w.cards[(SRC.name, SRC.source_id)] = {}
    w.stats.append(_advice(PROMOTE))
    bounded = _bounded(_standing(Rung("live")))
    monkeypatch.setattr(catalog.contract_view, "standing", lambda *_: bounded)
    return w


def _bounded(standing: Any) -> Any:
    """`standing` under terms that keep copies 28 days: index is cut to rolling(28)."""
    terms = Terms("bounded", 28)
    caps, flags = standing.contract.capabilities, standing.flags
    found = tuple(
        (ds, choice, modes.mode(caps, ds, terms, choice, **flags))
        for ds, choice, _ in standing.data_sets
    )
    return replace(standing, terms=terms, data_sets=found)


def _advice(*moves: Move) -> dict[str, Any]:
    body = advice_json(Advice(30, moves, read_at=READ))
    return cards._row(SRC, "advice", cards.NS, body=body)


def _ask(**over: Any) -> KnowledgeCatalogOutput:
    answer = catalog.handle_catalog(
        KnowledgeCatalogInput(org=cards.ORG, namespace=cards.NS, **over)
    )
    return asyncio.run(answer)


def _moves(out: KnowledgeCatalogOutput) -> list[Any]:
    (card,) = out.sources
    return card.mode_advice.moves if card.mode_advice else []


def test_a_viewer_reads_the_move_without_its_figures_or_apply(world: cards._World) -> None:
    (move,) = _moves(_ask())
    assert move.data_set == "documents" and move.current.name == "live"
    assert (move.to.name, move.to.days, move.to.ttl_s) == ("rolling", 28, None)
    assert move.reasons == ["reads_high", "latency_over_share", "capped_by_terms"]
    assert move.signals is None and move.applicable is False


def test_a_namespace_admin_reads_the_figures_and_may_apply(world: cards._World) -> None:
    world.admin = {cards.NS}
    out = _ask()
    (move,) = _moves(out)
    assert move.signals == {"live_calls_per_day": 60.0, "live_p95_share": 0.6}
    assert move.applicable is True
    (card,) = out.sources
    assert card.mode_advice is not None and card.mode_advice.window_days == 30
    # When its figures were read, not when a later generation carried them.
    assert card.mode_advice.computed_at == READ


def test_a_platform_admin_reads_the_figures_but_sets_no_mode_without_the_grant(
    world: cards._World,
) -> None:
    world.platform = True
    (move,) = _moves(_ask())
    assert move.signals is not None and move.applicable is False


def test_every_to_is_a_value_the_update_takes_unchanged(world: cards._World) -> None:
    for move in _moves(_ask()):
        sent = RungChoice.model_validate(move.to.model_dump())
        assert sent.rung() == Rung(move.to.name, days=move.to.days, ttl_s=move.to.ttl_s)


def test_a_move_that_no_longer_applies_is_not_shown(world: cards._World) -> None:
    # Written for a data set read at `cache`, which is read at `live` now.
    stale = Move("documents", Rung("cache", ttl_s=600), Rung("index"), "promote_index", (), {})
    world.stats = [_advice(stale)]
    (card,) = _ask().sources
    assert card.mode_advice is None


def test_a_generation_with_no_move_shows_none(world: cards._World) -> None:
    world.stats = [_advice()]
    (card,) = _ask().sources
    assert card.mode_advice is None


def test_the_advice_is_read_only_when_asked_for(world: cards._World) -> None:
    (card,) = _ask(fields=["mode"]).sources
    assert card.mode_advice is None
    assert all("advice" not in kinds for _, kinds in world.probe_reads)
    (card,) = _ask(fields=["mode_advice"]).sources
    assert card.mode_advice is not None and card.mode is None
    assert world.probe_reads[-1] == (cards.NS, ("advice",))


def test_unread_cards_show_no_advice(world: cards._World) -> None:
    world.cards_fail = True
    (card,) = _ask().sources
    assert card.mode_advice is None


def test_a_stored_generation_names_rungs_by_their_shape(world: cards._World) -> None:
    body = json.loads(world.stats[0]["body"])
    assert body["moves"][0]["to"] == {"name": "rolling", "days": 28, "ttl_s": None}
