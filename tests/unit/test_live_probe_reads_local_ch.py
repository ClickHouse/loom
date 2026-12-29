"""The check worker's probe reads (`specs.probes_due`, `specs.failing_count`) on
clickhouse-local against the production tables: only the approved operations of a
registration that serves (ready, not removed, its last passing check within its age, not
held for its environment tier) and calls with a credential of its own are due or counted,
the due ones of the orgs not refused, the longest unprobed first; the newest row of a
registration or an operation is the one read."""

from __future__ import annotations

import asyncio
import json

import pytest

from server.live.domain.model import Operation
from server.live.domain.spec import canonical_operation
from server.live.store import specs
from tests.fixtures.live.registrations import stored_override
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

_SPACING_S = 270
_MAX_AGE_S = 7200
# The deployment's tier the reads are asked with.
_TIER = "staging"


def _ago(seconds: int) -> str:
    return f"now64(3) - toIntervalSecond({seconds})"


def _source(
    name: str,
    *,
    org: str = "acme",
    version: int = 1,
    deleted: int = 0,
    mode: str = "service",
    state: str = "ready",
    ok_s_ago: int = 60,
    tier: str = "",
    tier_override: str = "",
) -> str:
    return (
        f"('{org}', 'team', '{name}', {version}, {deleted}, 'src-{name}', 'clickhouse', "
        f"'{mode}', 'd1', '{state}', {_ago(ok_s_ago)}, '{tier}', '{tier_override}')"
    )


def _op(
    name: str,
    op_id: str,
    *,
    org: str = "acme",
    digest: str = "d1",
    version: int = 1,
    deleted: int = 0,
    state: str = "active",
    probe: str = "failing",
    probed_s_ago: int = 900,
    definition: str | None = None,
) -> str:
    if definition is None:
        op = Operation(
            id=op_id,
            kind="query",
            title=op_id,
            description="An operation.",
            columns=(("day", "Date"),),
            body={"sql": "SELECT today() AS day"},
        )
        definition = json.dumps(canonical_operation(op))
    return (
        f"('{org}', 'team', '{name}', '{digest}', '{op_id}', {version}, {deleted}, "
        f"'{state}', '{definition}', '{probe}', {_ago(probed_s_ago)})"
    )


_SOURCES = [
    _source("served"),
    _source("stale", ok_s_ago=_MAX_AGE_S + 600),  # past its check's age
    _source("obo", mode="obo"),  # calls with each caller's identity
    _source("connected", mode="connected"),
    _source("refused", state="refused"),
    _source("removed"),
    _source("removed", version=2, deleted=1),
    _source("served", org="shut"),  # an org the pass takes no work of
    _source("held", tier="production"),  # held for its tier on a staging deployment
    _source(
        "other_pair",
        tier="production",
        tier_override=stored_override(deployment_tier="development"),
    ),
    _source("overridden", tier="production", tier_override=stored_override(deployment_tier=_TIER)),
]
_OPS = [
    _op("served", "errors", probed_s_ago=600),
    _op("served", "recent", probe="ok", probed_s_ago=1200),
    _op("served", "fresh", probed_s_ago=60),  # probed within the spacing
    _op("served", "", probe="unknown"),  # the spec's header row
    _op("served", "pending", state="pending"),
    _op("served", "old", digest="d0"),  # of a spec it no longer serves
    _op("served", "dropped"),
    _op("served", "dropped", version=2, deleted=1),
    _op("served", "unreadable", probe="ok", definition='{"id": 1}'),  # left out
    *(_op(name, "errors") for name in ("stale", "obo", "connected", "refused", "removed")),
    _op("served", "errors", org="shut", probe="ok"),
    _op("held", "errors", probed_s_ago=1800),
    _op("other_pair", "errors", probed_s_ago=1700),
    _op("overridden", "errors", probed_s_ago=900),
]
_CH = clickhouse_local.LocalCH(
    clickhouse_local.ddl("live_sources"),
    clickhouse_local.ddl("live_specs"),
    "INSERT INTO loom.live_sources (org, namespace, source_name, version, deleted, "
    "source_id, engine, credential_mode, active_spec, check_state, check_ok_at, tier, "
    "tier_override) VALUES " + ", ".join(_SOURCES),
    "INSERT INTO loom.live_specs (org, namespace, source_name, spec_digest, operation, "
    "version, deleted, state, definition, probe_state, probed_at) VALUES " + ", ".join(_OPS),
)


def _due(limit: int, tier: str = _TIER) -> list[tuple[str, str, str, str]]:
    found = asyncio.run(
        specs.probes_due(
            _SPACING_S,
            max_age_s=_MAX_AGE_S,
            deployment_tier=tier,
            refused=["shut"],
            limit=limit,
            ch=_CH,  # type: ignore[arg-type]
        )
    )
    return [(d.org, d.source_name, d.spec_digest, d.operation.id) for d in found]


def _failing(tier: str = _TIER) -> int:
    return asyncio.run(specs.failing_count(max_age_s=_MAX_AGE_S, deployment_tier=tier, ch=_CH))  # type: ignore[arg-type]


def test_only_a_serving_registrations_due_operations_are_read_oldest_first() -> None:
    """Fails when an operation of a registration held for its tier, which nothing probes,
    takes a place in the page ahead of one that serves."""
    assert _due(10) == [
        ("acme", "served", "d1", "recent"),
        ("acme", "overridden", "d1", "errors"),
        ("acme", "served", "d1", "errors"),
    ]
    assert _due(1) == [("acme", "served", "d1", "recent")]


def test_a_deployment_with_no_tier_holds_no_registration() -> None:
    assert [d[1] for d in _due(3, tier="")] == ["held", "other_pair", "served"]


def test_the_failing_count_covers_serving_registrations_alone() -> None:
    assert _failing() == 3  # served's `errors` and `fresh`, overridden's `errors`
    assert _failing(tier="") == 5  # and the two held for their tier
