"""The check worker's registration reads (`sources.due_for_check`, `sources.unsafe_counts`)
on clickhouse-local against the production table: a registration held for its
environment tier, which no check renews, is neither due nor counted as unsafe, so held
ones that are the longest unchecked never fill the page ahead of one that serves, and is
counted apart; an override for
the deployment's pair serves, one for another pair or one the broker cannot read holds,
as `registration_tiers.held` decides, and a deployment with no tier holds nothing."""

from __future__ import annotations

import asyncio
import json

import pytest

from server.core import environment_tier
from server.live.store import sources
from tests.fixtures.live.registrations import stored_override
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

_DAY_S = 86_400
_TIER = "staging"
# Overrides of the deployment's pair that `environment_tier.override_from_json` cannot
# read, so the broker holds the source: no reason or actor, a time that is no ISO time.
_PAIR = {"tier": "production", "deployment_tier": _TIER}
_UNREAD = {
    "no_reason": json.dumps(_PAIR | {"by": "human:admin@example.com", "at": "2026-12-01"}),
    "no_actor": json.dumps(_PAIR | {"reason": "a replica", "at": "2026-12-01"}),
    "bad_time": json.dumps(_PAIR | {"reason": "a replica", "by": "human:a", "at": "yesterday"}),
    "not_json": "{",
}


def _source(
    name: str, checked_days_ago: int, *, state: str = "ready", tier: str = "", override: str = ""
) -> str:
    """A registration last checked `checked_days_ago` days ago, whose last passing check
    is a month old."""
    return (
        f"('acme', 'team', '{name}', 1, 0, 'src-{name}', 'clickhouse', '{state}', "
        f"now64(3) - toIntervalSecond({checked_days_ago * _DAY_S}), "
        f"now64(3) - toIntervalSecond({30 * _DAY_S}), '{tier}', '{override}')"
    )


_SOURCES = [
    # The longest unchecked are held: production on a staging deployment.
    *(_source(f"held{n}", 10 - n, tier="production") for n in range(3)),
    *(_source(name, 8, tier="production", override=raw) for name, raw in _UNREAD.items()),
    _source(
        "other_pair", 7, tier="production", override=stored_override(deployment_tier="development")
    ),
    _source("held_refused", 7, state="refused", tier="development"),
    _source("overridden", 6, tier="production", override=stored_override(deployment_tier=_TIER)),
    _source("matched", 5, tier=_TIER),
    _source("inherited", 4),
    _source("refused", 3, state="refused"),
]
_CH = clickhouse_local.LocalCH(
    clickhouse_local.ddl("live_sources"),
    "INSERT INTO loom.live_sources (org, namespace, source_name, version, deleted, "
    "source_id, engine, check_state, checked_at, check_ok_at, tier, tier_override) VALUES "
    + ", ".join(_SOURCES),
)


def _due(limit: int, tier: str = _TIER) -> list[str]:
    found = asyncio.run(
        sources.due_for_check(
            3600,
            deployment_tier=tier,
            refused=[],
            limit=limit,
            ch=_CH,  # type: ignore[arg-type]
        )
    )
    return [str(r["source_name"]) for r in found]


def test_held_registrations_never_fill_the_page_of_due_checks() -> None:
    """Fails when registrations held for their tier, the longest unchecked, take the page
    ahead of one that serves."""
    assert _due(2) == ["overridden", "matched"]
    assert _due(10) == ["overridden", "matched", "inherited", "refused"]


def test_an_override_the_broker_cannot_read_holds_here_too() -> None:
    """Fails when the worker's rule serves a source the broker holds: no check would write
    it, so it would lead every page of due checks."""
    for name, raw in _UNREAD.items():
        check = environment_tier.check_stored(_TIER, "production", raw)
        assert environment_tier.held(check), name
    assert _due(len(_SOURCES)) == ["overridden", "matched", "inherited", "refused"]


def test_a_deployment_with_no_tier_checks_every_registration() -> None:
    assert _due(2, tier="") == ["held0", "held1"]
    assert len(_due(len(_SOURCES), tier="")) == len(_SOURCES)


def test_the_unsafe_counts_count_held_registrations_apart() -> None:
    """Fails when a hold, a tier configuration rather than a failing check, counts as a
    refused or stale registration, or goes uncounted, so a changed deployment tier that
    stops every source of another tier shows in no gauge."""
    counts = asyncio.run(sources.unsafe_counts(7200, deployment_tier=_TIER, ch=_CH))  # type: ignore[arg-type]
    # refused; overridden, matched, inherited; the nine whose tier holds them
    assert counts == (1, 3, 9)
    every = asyncio.run(sources.unsafe_counts(7200, deployment_tier="", ch=_CH))  # type: ignore[arg-type]
    assert every == (2, 7 + len(_UNREAD), 0)
