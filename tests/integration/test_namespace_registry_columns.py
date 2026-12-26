"""A namespace's memory protection and automatic clean-up, in process on the run's storage
authority: a value stored by hand survives a `namespace.register` that changes something
else, and the registry's two reads return both. No op takes or answers either."""

from __future__ import annotations

import os
from typing import Any

import pytest

from server.auth import namespace_rows
from server.core import pg
from server.identity.api.models import NamespaceListInput, NamespaceRegisterInput
from server.identity.app import namespace as app
from server.identity.store import namespaces as repo
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "team"
HELD = {"memory_protection": "people", "clean_up_auto": "misleading"}


def _held(row: dict[str, Any] | None) -> dict[str, Any]:
    assert row is not None
    return {c: row[c] for c in HELD}


async def test_register_keeps_clean_up_auto() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    org = unique_org("registry-columns")

    async def register(**fields: Any) -> None:
        sent = NamespaceRegisterInput(
            org=org, namespace=NS, owner_email="ana@example.com", **fields
        )
        await app.handle_namespace_register(sent)

    async with stores() as ch:
        await register(description="first")
        fresh = await repo.fetch_row(org, NS, ch=ch)
        assert _held(fresh) == dict.fromkeys(HELD, "")
        assert fresh is not None
        await namespace_rows.write(org, [{**fresh, **HELD}], edit=lambda row: row and row | HELD)
        await register(description="second")
        kept = await repo.fetch_row(org, NS, ch=ch)
        assert _held(kept) == HELD and kept and kept["description"] == "second"
        assert _held(await app._registry_row(org, NS)) == HELD
        page = app._listed_in_head if pg.enabled() else app._listed_in_clickhouse
        (listed,) = await page(NamespaceListInput(org=org), None, [], None)
        assert _held(listed) == HELD
