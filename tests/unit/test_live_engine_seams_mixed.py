# ruff: noqa: F811 — the `store` and `run` fixtures are imported and named in signatures
"""A build that predates an engine serves beside one that registered it, on one schema: the
older build adds no registration of that engine, its check pass leaves the engine's rows to
the build that serves it, and its legs answer `unavailable: registration_refused` with
nothing sent. Each case removes the adapter from this build's registry; the build before an
engine also refuses an add at its input model, whose `engine` does not name it (422)."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import LoomServerError
from server.live.api.models_sources import LiveSourceAddInput
from server.live.app import broker, engines, registrations
from server.live.app import sources as handlers
from server.live.domain import promql
from server.live.domain.model import Operation, Param, Spec
from server.live.workers import checks as worker
from tests.fixtures.live.registrations import registration
from tests.unit.test_live_check_pass import _NO_PROBES, _due, run  # noqa: F401 — fixture reuse
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse

# Each engine's add, and the stored fields its due registration holds beside its host.
_ADDS: dict[str, tuple[LiveSourceAddInput, dict[str, Any]]] = {
    "postgres": (
        LiveSourceAddInput(
            org="acme",
            namespace="team",
            name="orders",
            engine="postgres",
            host="pg.example.com",
            database="app",
            login="loom_reader",
            objects=["public.orders"],
            credential="s3cret",
        ),
        {},
    ),
    "promql": (
        LiveSourceAddInput(
            org="acme",
            namespace="team",
            name="metrics",
            engine="promql",
            host="metrics.example.com",
            promql={"auth": "none"},
        ),
        {"engine_json": '{"auth": "none"}'},
    ),
}

OP = Operation(
    id="current",
    kind="query",
    title="Current",
    description="The current value.",
    body={"promql": "up", "query": "instant"},
    params=(Param("time", "datetime"),),
    columns=promql.VECTOR,
)


@pytest.fixture(params=sorted(_ADDS))
def older_build(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """An engine this build lacks."""
    monkeypatch.delitem(engines.ENGINES, request.param)
    return str(request.param)


async def test_an_add_of_an_engine_the_build_lacks_is_refused(
    store: Store, older_build: str
) -> None:
    add, _ = _ADDS[older_build]
    with pytest.raises(LoomServerError) as e:
        await handlers.handle_add(add)
    assert e.value.extra["reason"] == "engine_unavailable"
    assert store.rows == [] and store.connects == []


async def test_a_check_pass_writes_nothing_for_an_engine_the_build_lacks(
    store: Store, run: dict[str, Any], older_build: str
) -> None:
    add, stored = _ADDS[older_build]
    _due(store, add.name, add.host or "", datetime(2026, 1, 1), engine=older_build, **stored)
    written = len(store.rows)
    assert await worker.run_pass() == {"checked": 0, "refused": 0} | _NO_PROBES
    assert len(store.rows) == written and run["checked"] == []


async def test_promql_legs_read_registration_refused_with_nothing_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(engines.ENGINES, "promql")
    reg = registration("metrics", engine="promql")

    async def head(org: str, ns: str, name: str, **_: Any) -> Any:
        return reg

    async def active_spec(reg: Any) -> Spec:
        return Spec("d1", reg.namespace, reg.source_name, {OP.id: OP})

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    result = await broker.run_service(
        "acme", "team", "metrics", "current", {}, time.monotonic() + 5
    )
    assert (result.state, result.reason) == ("unavailable", "registration_refused")
    assert result.stats is not None and result.stats.upstream_calls == 0
