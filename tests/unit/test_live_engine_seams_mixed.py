# ruff: noqa: F811 — the `store` and `run` fixtures are imported and named in signatures
"""A build that predates an engine serves beside one that registered it: the older build
adds no registration of that engine and leaves its rows to the build that serves it. Its
legs answer `unavailable: registration_refused` (`test_live_query_handler`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core.errors import LoomServerError
from server.live.api.models_sources import LiveSourceAddInput
from server.live.app import engines
from server.live.app import sources as handlers
from server.live.workers import checks as worker
from tests.unit.test_live_check_pass import _NO_PROBES, _due, run  # noqa: F401 — fixture reuse
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse


@pytest.fixture
def older_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(engines.ENGINES, "postgres")


@pytest.mark.usefixtures("older_build")
async def test_an_add_of_an_engine_the_build_lacks_is_refused(store: Store) -> None:
    add = LiveSourceAddInput(
        org="acme",
        namespace="team",
        name="orders",
        engine="postgres",
        host="pg.example.com",
        database="app",
        login="loom_reader",
        objects=["public.orders"],
        credential="s3cret",
    )
    with pytest.raises(LoomServerError) as e:
        await handlers.handle_add(add)
    assert e.value.extra["reason"] == "engine_unavailable"
    assert store.rows == [] and store.connects == []


@pytest.mark.usefixtures("older_build")
async def test_a_check_pass_writes_nothing_for_an_engine_the_build_lacks(
    store: Store, run: dict[str, Any]
) -> None:
    _due(store, "orders", "pg.example.com", datetime(2026, 1, 1), engine="postgres")
    written = len(store.rows)
    assert await worker.run_pass() == {"checked": 0, "refused": 0} | _NO_PROBES
    assert len(store.rows) == written and run["checked"] == []
